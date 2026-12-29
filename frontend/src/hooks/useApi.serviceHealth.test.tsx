import { cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api/client';
import { fetchServiceHealth, serviceCards } from '../services/api/serviceHealth';
import * as auth from './useAuth';
import { useAllServicesHealth } from './useApi';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it.each([
  { component: 'frontend-gateway', status: 'ready' },
  { component: 'sahool-platform', services: [{ name: 'auth-service', status: 'ok' }] },
  { status: 'ready' }, undefined, '<html>SPA</html>',
])('C03 rejects an unverified aggregate %j', body => {
  expect(serviceCards(body).every(row => row.status === 'unknown')).toBe(true);
});

it('C03 uses the aggregate once and never attributes ambiguous or missing identities', async () => {
  vi.spyOn(auth, 'useAuthSessionQueryIdentity').mockReturnValue(['t', 'u', 'owner', 1]);
  const get = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: {
    component: 'service-health',
    services: [
      { name: 'notification-agent', status: 'error', latency: 37 },
      { name: 'soil-service', status: 'ok', latency: 9 },
      { name: 'auth-service', status: 'ok' }, { name: 'auth-service', status: 'error' },
      { name: 'indicators-service', status: 'forbidden' },
      { name: 'platform', status: 'ok' },
    ],
  } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) =>
    <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const { result } = renderHook(() => useAllServicesHealth(), { wrapper });
  await waitFor(() => expect(result.current.data).toBeDefined());
  expect(get).toHaveBeenCalledTimes(1);
  expect(get).toHaveBeenCalledWith('/api/v1/settings', { params: { view: 'service-health' }, timeout: 5000 });
  const rows = result.current.data!;
  expect(rows).toHaveLength(7);
  expect(rows.find(row => row.name === 'notification-agent')?.latency).toBe(37);
  expect(rows.find(row => row.name === 'supervisor-agent')?.latency).toBeNull();
  expect(Object.fromEntries(rows.map(s => [s.name, s.status]))).toEqual({
    'auth-service': 'unknown', 'soil-service': 'ok', 'notification-agent': 'error',
    'vegetation-service': 'unknown', 'weather-service': 'unknown',
    'indicators-service': 'forbidden', 'supervisor-agent': 'unknown',
  });
});

it('C03 distinguishes an unobserved card from a measured zero millisecond response', () => {
  const rows = serviceCards({
    component: 'service-health',
    services: [
      { name: 'supervisor-agent', status: 'unknown', latency: null },
      { name: 'weather-service', status: 'ok', latency: 0 },
    ],
  });
  expect(rows.find(row => row.name === 'supervisor-agent')).toEqual({
    name: 'supervisor-agent', status: 'unknown', latency: null,
  });
  expect(rows.find(row => row.name === 'weather-service')?.latency).toBe(0);
});

it.each([401, 403, 503])('C03 aggregate HTTP %d never reports seven outages', async status => {
  vi.spyOn(kongApi, 'get').mockRejectedValue({ response: { status } });
  const rows = await fetchServiceHealth();
  expect(rows.every(row => row.status === (status === 503 ? 'unknown' : 'forbidden'))).toBe(true);
});
