import { cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { authApi, indicatorsApi, kongApi, soilApi, vegetationApi, weatherApi } from '../services/api';
import { probeVerdict, useAllServicesHealth } from './useApi';

// FE-02 (route-trace audit 2026-12-05): on the frontend gateway, `= /readyz` answers locally
// with component=frontend-gateway. The auth-service card used that answer as proof that auth
// was ready without ever reaching auth. A gateway-self answer must not read as "ok".

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it('treats a gateway-self readiness answer as unverified, not ok', () => {
  expect(probeVerdict({ status: 'ready', component: 'frontend-gateway' })).toBe('unknown');
  expect(probeVerdict({ status: 'ready', component: 'auth' })).toBe('ok');
  expect(probeVerdict({ status: 'ok' })).toBe('ok');
  expect(probeVerdict(undefined)).toBe('ok');
});

it('marks the auth card unverified when only the gateway answered', async () => {
  const gatewaySelf = { data: { status: 'ready', component: 'frontend-gateway' } };
  const serviceOk = { data: { status: 'ready' } };
  vi.spyOn(authApi, 'get').mockResolvedValue(gatewaySelf);
  for (const api of [indicatorsApi, vegetationApi, weatherApi, soilApi]) {
    vi.spyOn(api, 'get').mockResolvedValue(serviceOk);
  }
  vi.spyOn(kongApi, 'get').mockRejectedValue(new Error('spa html'));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;

  const { result } = renderHook(() => useAllServicesHealth(), { wrapper });
  await waitFor(() => expect(result.current.data).toBeDefined());
  const byName = Object.fromEntries((result.current.data ?? []).map((s) => [s.name, s.status]));
  expect(byName['auth-service']).toBe('unknown');
  expect(byName['soil-service']).toBe('ok');
  expect(byName['notification-agent']).toBe('error');
});
