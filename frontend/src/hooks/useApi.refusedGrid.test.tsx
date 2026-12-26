// The zones of an image raster-service refused never reach a screen, whichever screen asks.
import { cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { rasterApi } from '../services/api';
import { useIndicatorGrid } from './useApi';

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it.each([
  { quality_gate_passed: false, zones: 0 },
  { quality_gate_passed: true, zones: 1 },
])('a grid with approval $quality_gate_passed gives $zones zones', async ({ quality_gate_passed, zones }) => {
  vi.spyOn(rasterApi, 'get').mockResolvedValue({
    data: { grid: [[0.2]], zones: [{ id: 'z1' }], indicator_product: { quality_gate_passed } },
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) =>
    <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const { result } = renderHook(() => useIndicatorGrid('f1', 'ndvi'), { wrapper });
  await waitFor(() => expect(result.current.data).toBeDefined());
  expect(result.current.data?.zones).toHaveLength(zones);
  expect(result.current.data?.grid).toEqual([[0.2]]);
});
